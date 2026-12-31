function formatBackupDate(ts) {
  if (!ts) return '暂无';
  const m = String(ts).match(/^\d{4}-(\d{2}-\d{2})[ T](\d{2}:\d{2})/);
  return m ? `${m[1]} ${m[2]}` : String(ts);
}

let overviewSeq = 0, navBooted = false, patchesReqSeq = 0, backupsReqSeq = 0, logsReqSeq = 0, lastLogLines = [], MUSIC_WEB = null, configDirty = false, embyStatusCache = null;

const OV_NOISE_RE = /^(?:已加载补丁：|FnTools 服务已启动：|海报同步轮询线程已启动|已自动探测并载入|已补完 \d+ 条|补丁 .* 物理已生效|只同步两边都有的)/;

function renderOverview(opts = {}) {
  const seq = ++overviewSeq, vis = visiblePatches(), enabled = vis.filter(patchEnabled), broken = vis.filter(p => rowState(p) === 'error');
  $('#ov-sub').textContent = broken.length
    ? `${enabled.length} 项已开启 · ${broken.length} 项需处理`
    : (enabled.length ? `已开启 ${enabled.length} 项功能` : '尚未开启功能，可随时按需启用');
  const alerts = broken.map(p => `<div class="ov-alert">${icon('alert', 18)}<b>${esc(FEATURE_UI[p.meta.id]?.title || p.meta.name)} · 需处理</b><span>${esc(patchStatusText(p))}</span><button class="btn btn-sm" data-nav="logs">查看日志</button>${canReapply(p) ? `<button class="btn btn-sm primary" data-act="reapply" data-id="${esc(p.meta.id)}">预演并重新应用</button>` : `<button class="btn btn-sm primary" data-patch-open="${esc(p.meta.id)}" data-nav="group:${esc(patchGroupOf(p))}">去处理</button>`}</div>`).join('');
  const banner = broken.length || enabled.length ? '' : '<div class="recommend-banner"><span>还没有开启任何功能，推荐功能均可随时关闭并无损还原。</span><button class="btn btn-sm primary" data-act="enable-recommended">开启推荐功能</button></div>';
  const quick = enabled.filter(p => p.status?.enabled && p.status?.available).map(p => {
    const ui = FEATURE_UI[p.meta.id] || {}, pr = typeof ui.primary === 'function' ? ui.primary(p) : ui.primary;
    if (!pr || pr.act.endsWith('manage') || pr.act.endsWith('open-web')) return '';
    const toneAttr = ui.tone ? ` data-tone="${esc(ui.tone)}"` : '';
    return `<button type="button" class="ov-quick-item" data-act="${esc(pr.act)}" data-id="${esc(p.meta.id)}"><span class="feature-icon feature-icon--sm"${toneAttr}>${icon(ui.icon, 16)}</span><span class="ov-quick-item__text"><strong>${esc(pr.shortLabel || pr.label)}</strong><span>${esc(ui.short || ui.title || p.meta.name)}</span></span><span class="ov-quick-item__arrow">${icon('chevronRight', 15)}</span></button>`;
  }).join('');
  const embyOn = Boolean(CONFIG.emby_url && CONFIG.emby_token_set) || PATCHES.some(p => ['emby-poster-sync', 'library-cover-sync'].includes(p.meta.id) && patchEnabled(p));
  const embyKey = `${CONFIG.emby_url || ''}|${Boolean(CONFIG.emby_token_set)}`;
  const cachedEmby = embyOn && !opts.probeEmby && embyStatusCache && embyStatusCache.key === embyKey && (Date.now() - embyStatusCache.at) < 60000;
  const groupFoot = NAV.map(g => `${g.label} ${groupItems(g.id).filter(patchEnabled).length}/${groupItems(g.id).length}`).join(' · ');
  const kpi = (label, id, value, ic, extra = '', foot = '', act = '') => `<div class="ov-kpi"><div class="ov-kpi__head"><span class="ov-kpi__label">${icon(ic, 15)}${label}</span>${act}</div><span class="ov-kpi__value" id="${id}">${value}</span>${extra}<span class="ov-kpi__foot" id="${id}-foot">${foot}</span></div>`;
  const prog = vis.length ? `<progress class="ov-progress" value="${enabled.length}" max="${vis.length}"></progress>` : '';
  const embyInitFoot = !embyOn ? '在设置中连接 Emby' : (cachedEmby ? (embyStatusCache.ok ? '连接正常，同步就绪' : '连接异常，请检查设置') : '正在探测服务状态…');
  const sideCard = quick ? `<section class="panel"><div class="ov-panel__head"><h3 class="ov-title">常用操作</h3></div><div class="ov-quick-list">${quick}</div></section>` : '';
  const bkLink = '<button type="button" class="ov-kpi__link" data-nav="backups">管理</button>';
  $('#ov-body').innerHTML = `${alerts ? `<div class="ov-alerts">${alerts}</div>` : ''}${banner}<div class="ov-kpis">${kpi('已开启功能', 'ov-enabled', `${enabled.length} / ${vis.length}`, 'check', prog, esc(groupFoot))}${kpi('Emby 服务', 'ov-emby', embyOn ? (cachedEmby ? (embyStatusCache.ok ? '在线' : '离线') : '检测中…') : '未配置', 'film', '', embyInitFoot)}${kpi('最近备份', 'ov-backup', '<span class="skeleton"></span>', 'shield', '', '自动快照保护中', bkLink)}</div><div class="ov-workspace${quick ? '' : ' is-single'}">${sideCard}<section class="panel"><div class="ov-panel__head"><h3 class="ov-title">最近活动</h3><button type="button" class="btn btn-sm ghost" data-nav="logs">全部日志</button></div><div id="ov-activity"><div class="ov-skeleton"><span class="skeleton"></span><span class="skeleton"></span><span class="skeleton"></span></div></div></section></div>`;
  const live = () => seq === overviewSeq && currentView === 'home';
  const setKpi = (id, text, cls, title = '', foot = '') => {
    const el = live() && $(id);
    if (!el) return;
    el.textContent = text;
    if (cls) el.dataset.tone = cls; else delete el.dataset.tone;
    if (title) el.title = title; else el.removeAttribute('title');
    const fel = $(id + '-foot');
    if (fel && foot) fel.textContent = foot;
  };
  if (cachedEmby) setKpi('#ov-emby', embyStatusCache.ok ? '在线' : '离线', embyStatusCache.ok ? 'ok' : 'err', '', embyStatusCache.ok ? '连接正常，同步就绪' : '连接异常，请检查设置');
  else if (embyOn) api('/api/test/emby', { method: 'POST', body: {} }).then(r => { embyStatusCache = { key: embyKey, ok: Boolean(r.ok), at: Date.now() }; setKpi('#ov-emby', r.ok ? '在线' : '离线', r.ok ? 'ok' : 'err', '', r.ok ? '连接正常，同步就绪' : '连接异常，请检查设置'); }).catch(() => { embyStatusCache = { key: embyKey, ok: false, at: Date.now() }; setKpi('#ov-emby', '离线', 'err', '', '连接异常，请检查设置'); });
  api('/api/backups').then(r => {
    const list = r.backups || [], active = list.filter(b => b.applied && !b.reverted).length;
    const latest = list.map(b => b.created_at).filter(Boolean).sort().pop();
    setKpi('#ov-backup', formatBackupDate(latest), '', latest || '', list.length ? `共 ${list.length} 份快照（${active} 份生效中）` : '启用功能时将自动留存');
  }).catch(() => setKpi('#ov-backup', '—'));
  api('/api/logs?type=app&lines=300').then(r => {
    const rows = [];
    for (const raw of (r.lines || []).slice().reverse()) {
      const m = LOG_RE.exec(String(raw).trim());
      if (!m || m[3] === 'http') continue;
      const lv = (m[2] || '').toUpperCase(), msg = m[4] || '';
      if (lv === 'DEBUG' || (lv === 'INFO' && OV_NOISE_RE.test(msg))) continue;
      rows.push(`<div class="ov-act ${lv === 'ERROR' ? 'err' : lv.startsWith('WARN') ? 'warn' : ''}"><time>${esc(m[1].slice(11, 16))}</time><i class="ov-act__dot"></i><span>${esc(msg)}</span></div>`);
      if (rows.length >= 6) break;
    }
    const el = live() && $('#ov-activity');
    if (el) el.innerHTML = rows.join('') || '<div class="empty-state"><b>近期运行平稳</b>暂无新的同步记录或告警，可点击右上角查看全部日志。</div>';
  }).catch(() => { const el = live() && $('#ov-activity'); if (el) el.innerHTML = '<div class="empty-state"><b>日志加载失败</b>可到「日志」页查看原始记录。</div>'; });
}

const VALID_TABS = new Set(['home', 'backups', 'logs', 'config']);
function navigate(view) {
  if (!view || (!VALID_TABS.has(view) && !view.startsWith('group:'))) view = 'home';
  if (view.startsWith('group:')) view = NAV.length ? (NAV.some(g => 'group:' + g.id === view) ? view : 'group:' + NAV[0].id) : 'home';
  currentView = view;
  try { localStorage.setItem(VIEW_KEY, view); } catch (_) {}
  const tab = view === 'group:docker' ? 'icons' : (view.startsWith('group:') ? 'patches' : view);
  ['home', 'icons', 'patches', 'config', 'backups', 'logs'].forEach(t => $('#tab-' + t).classList.toggle('hidden', t !== tab));
  document.body.classList.toggle('view-icons', tab === 'icons');
  document.querySelectorAll('.nav-item[data-nav]').forEach(b => b.dataset.nav === view ? b.setAttribute('aria-current', 'page') : b.removeAttribute('aria-current'));
  ({ home: () => renderOverview({ probeEmby: true }), icons: renderIconsPage, patches: renderPatchGroup, backups: loadBackups, logs: loadLogs })[tab]?.();
}

async function loadPatches(prefetched = null) {
  const seq = ++patchesReqSeq, res = prefetched || await api('/api/patches');
  if (seq !== patchesReqSeq) return;
  PATCHES = res.patches || [];
  renderNav();
  if (!navBooted) { navBooted = true; navigate(currentView); }
  else if (currentView === 'group:docker') renderIconsPage({ refreshActiveTab: false });
  else if (currentView.startsWith('group:')) renderPatchGroup();
  else if (currentView === 'home') renderOverview();
  refreshOpenFeatureDrawer();
}

function syncSecretInput(el) {
  const k = el.dataset.k || el.dataset.fk;
  if (!k) return;
  if (el.dataset.origPlaceholder === undefined) el.dataset.origPlaceholder = el.placeholder || '';
  const isSet = Boolean(CONFIG[k + '_set']);
  el.value = ''; delete el.dataset.cleared;
  el.placeholder = isSet ? '已配置，留空保持不变；输入新值覆盖' : el.dataset.origPlaceholder;
  el.closest('.secret-input-wrap')?.querySelector(`[data-clear-secret="${k}"]`)?.classList.toggle('hidden', !isSet);
}

function renderConfigForm() {
  setConfigDirty(false);
  document.querySelectorAll('#tab-config [data-instant-cfg]').forEach(el => { el.checked = configEnabled(el.dataset.instantCfg); });
  document.querySelectorAll('#tab-config [data-k]').forEach(el => {
    const k = el.dataset.k;
    if (SECRET_FIELDS.has(k)) { syncSecretInput(el); return; }
    const v = CONFIG[k] ?? '';
    el.value = el.dataset.bool ? ((v === true || v === 'true') ? 'true' : 'false') : (el.dataset.array ? (Array.isArray(v) ? v.join(',') : v) : v);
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
    if (el.dataset.bool) v = v === 'true' || v === true;
    else if (el.dataset.array) v = v ? v.split(',').map(s => s.trim()).filter(Boolean) : [];
    else if (el.type === 'number' && v === '' && el.dataset.min) return;
    else if (el.type === 'number') v = v === '' ? 0 : Number(v);
    out[key] = v;
  });
  return out;
}
const collectConfigFromTabs = () => collectConfigFields($('#tab-config'), 'k');

function backupStatus(b) {
  if (b.phase === 'corrupt') return '<span class="badge warn">记录损坏</span>';
  if (b.reverted || b.phase === 'reverted') return '<span class="badge off">已回滚</span>';
  if (b.phase === 'rollback-pending') return '<span class="badge warn">回滚未完成</span>';
  if (b.phase === 'pending') return '<span class="badge warn">应用未完成</span>';
  return b.applied ? '<span class="badge ok">生效中</span>' : '<span class="badge warn">未完成</span>';
}

async function loadBackups() {
  const seq = ++backupsReqSeq, body = $('#backup-body');
  let res;
  try { res = await api('/api/backups'); } catch (err) {
    if (seq === backupsReqSeq && body) body.innerHTML = `<div class="panel"><div class="empty-state"><b>加载备份失败</b>${esc(err?.message || '请稍后重试')}</div></div>`;
    return;
  }
  if (seq !== backupsReqSeq) return;
  const list = res.backups || [];
  if (!list.length) { body.innerHTML = '<div class="panel"><div class="empty-state"><b>还没有备份记录</b>每次启用功能前，工具箱都会先自动快照，之后可在这里预演并还原。</div></div>'; return; }
  const nameOf = (id) => !id ? '未知（已损坏）' : (id === 'music-artist-enhancer' ? '飞牛音乐网页入口（随音乐功能启停）' : ((PATCHES.find(p => p.meta.id === id)?.meta.name) || id));
  const rowHtml = (b) => `<div class="bk-row"><div class="bk-row__main"><div class="bk-row__title"><span>${esc(nameOf(b.patch_id))}</span>${backupStatus(b)}</div><div class="bk-row__meta" title="快照编号：${esc(b.backup_id)}">${esc(b.created_at || '—')} · ${esc(b.items)} 项文件快照</div></div><div class="bk-row__actions">${b.reverted || b.phase === 'corrupt' ? '' : `<button type="button" class="btn btn-sm" data-rb="${esc(b.backup_id)}">预演回滚</button>`}${b.in_use_by ? `<button type="button" class="btn btn-sm ghost" data-del-backup="${esc(b.backup_id)}" data-in-use="${esc(b.in_use_by)}" data-applied="true" title="${esc(nameOf(b.in_use_by))} 当前生效的恢复点：建议先停用或回滚，点击可二次确认强制删除">强制删除</button>` : `<button type="button" class="btn btn-sm ghost" data-del-backup="${esc(b.backup_id)}" data-applied="${Boolean(!b.reverted)}" title="删除此备份记录">删除</button>`}</div></div>`;
  const active = list.filter(b => b.applied && !b.reverted && b.phase !== 'corrupt'), history = list.filter(b => !(b.applied && !b.reverted && b.phase !== 'corrupt'));
  const groupHtml = (title, items) => items.length ? `<div class="bk-group"><div class="bk-group__head"><span>${title}</span><span class="badge off">${items.length}</span></div><div class="panel">${items.map(rowHtml).join('')}</div></div>` : '';
  body.innerHTML = groupHtml('当前生效快照', active) + groupHtml('历史记录', history);
}

async function loadLogs() {
  const seq = ++logsReqSeq, view = $('#log-view');
  try {
    const res = await api(`/api/logs?type=${$('#log-type').value}&lines=300`);
    if (seq !== logsReqSeq) return;
    lastLogLines = res.lines || []; renderLogs(lastLogLines);
  } catch (err) { if (seq === logsReqSeq && view) { lastLogLines = []; view.innerHTML = `<div class="log-empty">日志加载失败：${esc(err?.message || '请稍后重试')}</div>`; } }
}

const LOG_RE = /^\[([\d\-: ]+)\]\s*\[(\w+)\]\s*(?:\[([^\]]+)\])?\s*([\s\S]*)$/;

function renderLogs(lines) {
  const view = $('#log-view'), counts = { '': lines.length, ERROR: 0, WARNING: 0, INFO: 0 };
  const filter = (view.dataset.filter || '').toUpperCase(), q = (view.dataset.q || '').trim().toLowerCase(), rows = [];
  for (const raw of lines) {
    const m = LOG_RE.exec(String(raw).trim());
    let time = '', level = 'INFO', tag = '', msg = String(raw);
    if (m) { time = m[1]; level = (m[2] || 'INFO').toUpperCase(); tag = m[3] || ''; msg = m[4] || ''; }
    const kind = level === 'WARN' ? 'WARNING' : level;
    if (kind in counts) counts[kind] += 1;
    if (filter && kind !== filter) continue;
    if (q && !String(raw).toLowerCase().includes(q)) continue;
    const cls = ({ ERROR: 'err', WARNING: 'warn', INFO: 'info', DEBUG: 'dbg' })[kind] || 'dbg';
    rows.push(`<div class="log-row ${cls}"><span class="log-time" title="${esc(time)}">${esc(time.slice(11) || time)}</span><span class="log-lv">${esc(kind === 'WARNING' ? 'WARN' : kind)}</span><span class="log-msg">${tag ? '<span class="log-tag">' + esc(tag) + '</span>' : ''}${markKeyword(highlightLog(esc(msg)), q)}</span></div>`);
  }
  const labels = { '': '全部', ERROR: '错误', WARNING: '警告', INFO: '信息' };
  document.querySelectorAll('#log-filters .log-chip').forEach(btn => {
    const lv = btn.dataset.level || '';
    btn.innerHTML = `${labels[lv] || lv}<span class="log-chip__n">${counts[lv] ?? 0}</span>`;
  });
  if (!lines.length) { view.innerHTML = '<div class="log-empty">暂无日志</div>'; return; }
  view.innerHTML = rows.join('') || `<div class="log-empty">${filter && q ? '当前筛选条件下没有匹配的日志' : filter ? `最近 300 行内没有 ${esc(filter)} 级别日志` : '没有包含该关键词的日志'}</div>`;
  view.scrollTop = 0;
}

function highlightLog(text) {
  return text
    .replace(/(&quot;\s+)(5\d\d)\b/g, '$1<b class="log-hl err">$2</b>')
    .replace(/(&quot;\s+)(4\d\d)\b/g, '$1<b class="log-hl warn">$2</b>')
    .replace(/(&quot;\s+)(200|204|304)\b/g, '$1<b class="log-hl ok">$2</b>')
    .replace(/(失败|错误|异常|未找到|不支持)/g, '<b class="log-hl err">$1</b>')
    .replace(/(已启用|已生效|已启动|已停止|成功|就绪)/g, '<b class="log-hl ok">$1</b>');
}

function markKeyword(html, q) {
  if (!q) return html;
  const re = new RegExp(q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'gi');
  return html.split(/(&(?:#\d+|#x[\da-fA-F]+|[a-zA-Z]+);|<[^>]+>)/).map((seg, i) => i % 2 ? seg : seg.replace(re, m => `<mark class="log-mark">${m}</mark>`)).join('');
}

async function loadEnv() {
  const env = await api('/api/env');
  $('#ver').textContent = 'v' + env.app_version;
}

function setConfigDirty(dirty) {
  configDirty = Boolean(dirty);
  $('#settings-save-bar')?.classList.toggle('hidden', !configDirty);
}
window.addEventListener('beforeunload', (e) => { if (configDirty) { e.preventDefault(); e.returnValue = ''; } });

document.addEventListener('input', (e) => {
  if (e.target.closest('#tab-config [data-k]')) setConfigDirty(true);
  if (e.target.matches?.('.fn-feature-drawer [data-fk]')) { e.target.dataset.draft = '1'; setDrawerDirty(e.target.closest('.fn-feature-drawer'), true); }
  const input = e.target.closest('input[data-k], input[data-fk]');
  if (input && SECRET_FIELDS.has(input.dataset.k || input.dataset.fk) && input.value !== '') delete input.dataset.cleared;
});

async function runBtnAction(btn, fn) {
  btn.disabled = true;
  try { return await fn(); } finally { btn.disabled = false; }
}

document.addEventListener('click', async (e) => {
  const clearSecretBtn = e.target.closest('[data-clear-secret]');
  if (clearSecretBtn) {
    const input = clearSecretBtn.closest('.secret-input-wrap')?.querySelector('input');
    if (input) {
      input.value = ''; input.dataset.cleared = '1'; input.dataset.draft = '1';
      if (input.closest('#tab-config')) setConfigDirty(true);
      const dr = input.closest('.fn-feature-drawer');
      if (dr) setDrawerDirty(dr, true);
      input.placeholder = '已标记清除，保存后生效'; clearSecretBtn.classList.add('hidden'); input.focus();
    }
    return;
  }
  const navBtn = e.target.closest('[data-nav], [data-nav-link]');
  if (navBtn) {
    e.preventDefault();
    const targetView = navBtn.dataset.nav || navBtn.dataset.navLink;
    if (currentView === 'config' && configDirty && targetView !== 'config') {
      const leave = await askConfirm({ title: '有未保存的设置', desc: '当前设置页有尚未保存的修改，离开后这些修改将丢失。', confirmText: '放弃修改并离开', cancelText: '留在设置' });
      if (!leave) return;
      renderConfigForm();
    }
    closeFeatureDrawer();
    const patchOpen = navBtn.dataset.patchOpen;
    if (patchOpen) {
      const tab = ({ 'docker-icon-manager': 'images', 'compose-icons': 'compose', 'fnos-app-icons': 'apps' })[patchOpen];
      if (tab) { openIconWorkbench(tab).catch(() => {}); return; }
      navigate(targetView); openFeatureDrawer(patchOpen); return;
    }
    navigate(targetView); return;
  }
  const head = e.target.closest('.feature-head');
  if (head && (e.target.closest('[data-open-drawer]') || !e.target.closest('button, label, input, select, a'))) {
    const fid = head.closest('.feature-row')?.dataset.feature;
    if (fid) { openFeatureDrawer(fid); return; }
  }
  const recBtn = e.target.closest('[data-act="enable-recommended"], #btn-enable-recommended');
  if (recBtn) { enableRecommended(recBtn); return; }
  const pruneBtn = e.target.closest('#btn-prune-reverted');
  if (pruneBtn) {
    if (!await askConfirm({ title: '清理已回滚记录', desc: '将删除所有状态为「已回滚」的历史备份记录及其磁盘快照。', note: '这些快照已经回滚过，删除后不再需要；不影响当前生效的补丁。', confirmText: '清理' })) return;
    await runBtnAction(pruneBtn, async () => {
      try {
        const r = await api('/api/backups/prune-reverted', { method: 'POST', body: {} });
        toast(r.message || `已清理 ${r.count || 0} 条记录`, r.ok ? 'ok' : 'err');
        await loadBackups();
      } catch (err) { toast('清理备份失败：' + err.message, 'err'); }
    });
    return;
  }
  const delBtn = e.target.closest('[data-del-backup]');
  if (delBtn) {
    const inUse = delBtn.dataset.inUse || '';
    const ownerName = inUse === 'music-artist-enhancer' ? '飞牛音乐网页入口' : (PATCHES.find(p => p.meta.id === inUse)?.meta.name || inUse);
    const title = inUse ? '强制删除生效中的恢复点' : '删除这条备份';
    const desc = inUse
      ? `该备份是「${ownerName}」当前关联的恢复点。建议先停用该功能或执行回滚；若确认放弃此快照，强制删除将移除备份文件并解除引用（不影响当前已生效状态）。`
      : (delBtn.dataset.applied === 'true' ? '该备份尚未回滚，删除后将无法通过此快照还原。确认删除该备份记录？' : '确认删除该备份记录？');
    if (!await askConfirm({ title, desc, danger: true, confirmText: inUse ? '强制删除' : '删除' })) return;
    await runBtnAction(delBtn, async () => {
      try {
        const r = await api(`/api/backups/${encodeURIComponent(delBtn.dataset.delBackup)}/delete`, { method: 'POST', body: { force: Boolean(inUse) } });
        toast(r.ok ? (r.message || '备份记录已删除') : ('删除失败：' + (r.error || '未知错误')), r.ok ? 'ok' : 'err');
        await loadBackups();
      } catch (err) { toast('删除备份失败：' + err.message, 'err'); }
    });
    return;
  }
  const rbBtn = e.target.closest('[data-rb]');
  if (rbBtn) { showBackupPreview(rbBtn.dataset.rb); return; }

  const actBtn = e.target.closest('[data-act]');
  if (!actBtn) return;
  const act = actBtn.dataset.act, pid = actBtn.dataset.id;

  if (act === 'dry-run') {
    await runBtnAction(actBtn, async () => {
      try {
        const r = await api(`/api/patches/${pid}/enable`, { method: 'POST', body: { dry_run: true } });
        toast(`预演完成：${r.message || '就绪'}`, r.ok ? 'ok' : 'err');
        (r.actions || []).forEach(a => toast('· ' + a));
        (r.warnings || []).forEach(a => toast('! ' + a, 'err'));
      } catch (err) { toast('预演失败：' + (err.message || err), 'err'); }
    });
  } else if (act === 'reapply') {
    const patch = PATCHES.find(p => p.meta.id === pid);
    if (!patch || !canReapply(patch)) return;
    actBtn.disabled = true;
    try {
      const path = `/api/patches/${encodeURIComponent(pid)}/enable`, plan = await api(path, { method: 'POST', body: { dry_run: true } });
      if (!plan.ok || plan.warnings?.some(w => /预演|清理/.test(w))) { toast([plan.message, ...(plan.warnings || [])].filter(Boolean).join(' · ') || '兼容性检查未通过', 'err'); return; }
      actBtn.disabled = false;
      if (!await askConfirm({ title: `重新应用${patch.meta.name}`, desc: plan.message, list: plan.actions || [], note: ['执行时会再次检查当前版本与文件。', ...(plan.warnings || [])].join(' '), confirmText: '重新应用' })) return;
      actBtn.disabled = true;
      const r = await api(path, { method: 'POST', body: {} });
      toast(r.ok ? `重新应用成功：${r.message || ''}` : `重新应用失败：${r.message || ''}`, r.ok ? 'ok' : 'err');
      await loadPatches();
    } catch (err) { toast('重新应用失败：' + err.message, 'err'); } finally { actBtn.disabled = false; }
  } else if (act === 'poster-exceptions') {
    showPosterExceptions();
  } else if (act === 'lyrics-import-candidates') {
    showLyricsImportCandidates();
  } else if (act === 'video-nfo') {
    showVideoNfo();
  } else if (act === 'diagnose') {
    await runBtnAction(actBtn, async () => {
      try {
        const r = await api('/api/patch-custom/emby-poster-sync/diagnose', { method: 'POST', body: { limit: 30 } });
        if (!r.ok) { toast('诊断失败：' + (r.error || '未知原因'), 'err'); return; }
        showDiagnose(r);
      } catch (err) { toast('诊断失败：' + (err.message || err), 'err'); }
    });
  } else if (act === 'poll' || act === 'poll-force') {
    const force = act === 'poll-force';
    if (force && !await askConfirm({ title: '全量重新同步 Emby 海报', desc: '将重新处理全部 Emby 条目，已匹配影片的海报、背景和 Logo 会被 Emby 当前图片覆盖，耗时较长。', confirmText: '开始重新同步' })) return;
    await runBtnAction(actBtn, async () => {
      try {
        const r = await api('/api/patch-custom/emby-poster-sync/poll', { method: 'POST', body: { dry_run: false, force } });
        toast(`扫描完成：检查 ${r.checked || 0}，变化 ${r.changed || 0}，同步 ${r.synced?.length || 0}，未匹配 ${r.unmatched?.length || 0}，失败 ${r.errors?.length || 0}${r.message ? '　' + r.message : ''}`, r.ok === false || r.errors?.length ? 'err' : 'ok');
        await loadPatches();
      } catch (err) { toast('扫描失败：' + (err.message || err), 'err'); }
    });
  } else if (act === 'poster-unlock') {
    const base = '/api/patch-custom/emby-poster-sync/unlock-locked';
    await runBtnAction(actBtn, async () => {
      try {
        const plan = await api(base, { method: 'POST', body: { dry_run: true } });
        if (!plan.count) { toast('没有需要解除的锁定（只处理本版本起由工具箱同步过的条目）'); return; }
        if (!await askConfirm({ title: '解除海报锁定', desc: `将解除 ${plan.count} 个条目由工具箱同步时加上的图片锁定，图片本身不变；之后飞牛影视「刷新元数据」可能用刮削图覆盖。`, confirmText: '解除锁定' })) return;
        const r = await api(base, { method: 'POST', body: { dry_run: false } });
        toast(`已解除 ${r.unlocked?.length || 0} 个，失败 ${r.errors?.length || 0}`, r.errors?.length ? 'err' : 'ok');
        (r.errors || []).forEach(e => toast(`! ${e.name || e.guid}：${e.error}`, 'err'));
      } catch (err) { toast('解除锁定失败：' + err.message, 'err'); }
    });
  } else if (act === 'libcover-plan' || act === 'libcover-sync' || act === 'libcover-restore') {
    if (act === 'libcover-restore' && !await askConfirm({ title: '还原默认封面', desc: '已同步的媒体库将恢复为飞牛自动拼图封面；若保持启用，下次检查会再次同步。', confirmText: '还原' })) return;
    await runBtnAction(actBtn, async () => {
      try {
        const ep = act === 'libcover-plan' ? 'plan' : act === 'libcover-sync' ? 'sync' : 'restore-default';
        const r = await api(`/api/patch-custom/library-cover-sync/${ep}`, { method: 'POST', body: {} });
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
      } catch (err) { toast('操作失败：' + (err.message || err), 'err'); }
    });
  } else if (act === 'upgrade-patch') {
    await runBtnAction(actBtn, async () => {
      try {
        const r = await api(`/api/patches/${pid}/enable`, { method: 'POST', body: {} });
        toast(r.ok ? `已平滑升级：${r.message || '生效'}` : `升级失败：${r.message || ''}`, r.ok ? 'ok' : 'err');
        await loadPatches();
      } catch (err) { toast('升级失败：' + err, 'err'); }
    });
  } else if (act === 'music-album-maintenance') {
    showAlbumMaintenance();
  } else if (act === 'music-combo-preview') {
    showComboArtistPreview();
  } else if (act === 'music-align-now') {
    await runBtnAction(actBtn, async () => {
      try {
        const r = await api('/api/patch-custom/music-artist-align/align-now', { method: 'POST', body: {} });
        toast(r.ok ? (r.message || '增量净化完成') : ('净化失败：' + (r.error || '未知错误')), r.ok ? 'ok' : 'err');
        await loadPatches();
      } catch (err) { toast('增量净化失败：' + err.message, 'err'); }
    });
  } else if (act === 'music-metadata-drift') {
    const label = actBtn.textContent; actBtn.disabled = true; actBtn.textContent = '检测中…';
    toast('正在对比文件内嵌标签与飞牛库里的值，请稍候…', '');
    try {
      const r = await api('/api/patch-custom/music-artist-enhancer/metadata-drift');
      if (!r.ok) throw new Error(r.error || '检测失败');
      showMetadataDrift(r.data);
    } catch (err) { toast('检测失败：' + (err.message || err), 'err'); } finally { actBtn.disabled = false; actBtn.textContent = label; }
  } else if (act === 'music-fill-missing-years') {
    const label = actBtn.textContent; actBtn.disabled = true; actBtn.textContent = '读取歌曲时间…';
    try {
      const token = readMusicToken();
      if (!token) throw new Error('请先在当前浏览器登录飞牛音乐，再回来补全年份');
      const preview = await api('/api/patch-custom/music-artist-enhancer/missing-years');
      if (!preview.ok) throw new Error(preview.error || '扫描失败');
      const items = preview.data?.items || [];
      if (!items.length) { toast(preview.data?.checked ? `检查了 ${preview.data.checked} 首年份为空的歌曲，内嵌时间字段没有可补年份` : '曲库里没有空缺年份', ''); return; }
      const samples = items.slice(0, 6).map(i => `${i.title || '未命名歌曲'}：${i.year}`).join('；');
      if (!await askConfirm({ title: '补齐空缺年份', desc: `从歌曲内嵌的时间字段找到 ${items.length} 首可补年份的曲目。${samples ? `示例：${samples}${items.length > 6 ? '……' : ''}` : ''}`, list: ['只补飞牛音乐里目前为空的年份，不覆盖已有年份', '年份只读取歌曲自身的 YEAR / DATE / RELEASEDATE 等时间字段', '标题、专辑、歌手、封面、收藏、播放历史和歌单均不改动'], confirmText: '补全年份' })) return;
      let refreshed = 0, failed = 0, alreadySet = 0;
      for (let i = 0; i < items.length; i += 100) {
        actBtn.textContent = `补齐中 ${Math.min(i + 100, items.length)} / ${items.length}`;
        const r = await api('/api/patch-custom/music-artist-enhancer/refresh-missing-years', { method: 'POST', body: { guids: items.slice(i, i + 100).map(x => x.guid), token } });
        if (!r.ok) throw new Error(r.error || r.data?.error || '写入失败');
        refreshed += r.data?.refreshed || 0; failed += r.data?.failed_count || 0; alreadySet += r.data?.already_set || 0;
      }
      toast(`年份补齐完成：写入 ${refreshed} 首${alreadySet ? `，跳过已有年份 ${alreadySet} 首` : ''}${failed ? `，失败 ${failed} 首` : ''}`, failed ? 'err' : 'ok');
      await loadPatches();
    } catch (err) { toast('补全年份失败：' + (err.message || err), 'err'); } finally { actBtn.disabled = false; actBtn.textContent = label; }
  } else if (act === 'music-import-local' || act === 'music-force-refresh') {
    const force = act === 'music-force-refresh';
    if (force && !await askConfirm({ title: '重导本地封面', desc: '忽略时间戳，把本地 artist.jpg 全部重新导入一遍。', list: ['只处理歌手封面，不改动曲目标题 / 歌手 / 风格等内嵌信息', '已是最新的歌手会一并重导，耗时略长'], confirmText: '重导封面' })) return;
    toast(force ? '正在强制刷新本地封面...' : '正在扫描本地 artist.jpg 并导入官方封面库...', '');
    await runBtnAction(actBtn, async () => {
      try {
        const r = await api('/api/patch-custom/music-artist-enhancer/scan-import-local', { method: 'POST', body: { force } });
        if (r.ok && r.data) {
          const up = r.data.up_to_date_count || 0;
          toast(force ? `强制刷新完成！已重新导入 ${r.data.imported_count || 0} 位歌手封面。` : `导入完成：新导入 ${r.data.imported_count || 0} 位${up ? `，${up} 位已是最新` : ''}。`, 'ok');
        } else toast('导入未完成：' + (r.error || '未知原因'), 'err');
        await loadPatches();
      } catch (err) { toast('导入失败：' + err, 'err'); }
    });
  } else if (act === 'music-import-album-covers' || act === 'music-force-album-covers') {
    const force = act === 'music-force-album-covers';
    if (force && !await askConfirm({ title: '重导专辑封面', desc: '忽略当前封面记录，把独占专辑目录内的 Cover.*/cover.*/folder.* 全部重新导入一遍。', list: ['自动跳过多专辑共享目录（如平铺单曲目录）与多目录封面冲突专辑', '不删除仍被单曲引用的原内嵌封面文件，不影响单曲独立封面'], confirmText: '重导专辑封面' })) return;
    toast(force ? '正在强制重导本地专辑封面...' : '正在扫描独占专辑目录 Cover/cover/folder 封面并导入...', '');
    await runBtnAction(actBtn, async () => {
      try {
        const r = await api('/api/patch-custom/music-artist-cover/scan-import-album-covers', { method: 'POST', body: { force } });
        if (r.ok && r.data) {
          const d = r.data, up = d.up_to_date_count || 0, sh = d.shared_dir_skipped_count || 0, cf = d.conflict_count ?? (d.conflicts || []).length, er = (d.errors || []).length;
          toast(`专辑封面${force ? '重导' : '导入'}完成：更新 ${d.imported_count || 0} 张${up ? `，${up} 张已是最新` : ''}${sh ? `，跳过共享目录 ${sh} 张` : ''}${cf ? `，跳过冲突 ${cf} 张` : ''}${er ? `，异常 ${er} 张` : ''}。`, er ? 'err' : 'ok');
        } else toast('专辑封面导入未完成：' + (r.error || '未知原因'), 'err');
        await loadPatches();
      } catch (err) { toast('专辑封面导入失败：' + err, 'err'); }
    });
  } else if (act === 'discard-feature') {
    const panel = actBtn.closest('.fn-feature-drawer');
    panel?.querySelectorAll('[data-fk]').forEach(el => { delete el.dataset.draft; });
    refreshOpenFeatureDrawer();
  } else if (act === 'save-feature') {
    const panel = actBtn.closest('.fn-feature-drawer'), body = collectConfigFields(panel, 'fk');
    await runBtnAction(actBtn, async () => {
      try {
        const r = await api('/api/config', { method: 'POST', body });
        if (!r.ok) throw new Error(r.error || '保存失败');
        CONFIG = r.config || { ...CONFIG, ...body };
        panel.querySelectorAll('[data-secret]').forEach(syncSecretInput);
        panel.querySelectorAll('[data-fk]').forEach(el => { delete el.dataset.draft; });
        setDrawerDirty(panel, false);
        if (PATCHES.find(x => x.meta.id === pid)?.status?.enabled) {
          const res = await api(`/api/patches/${pid}/enable`, { method: 'POST', body: {} });
          if (!res.ok) throw new Error(res.message || '重新应用失败');
        }
        toast('参数已保存', 'ok'); await loadPatches();
      } catch (err) { toast('保存失败：' + (err.message || err), 'err'); }
    });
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

function musicWebOrigin() {
  const statusWeb = (typeof PATCHES !== 'undefined' && Array.isArray(PATCHES))
    ? PATCHES.find(x => x.meta?.id === 'music-artist-cover')?.status?.details?.music_web : null;
  const web = MUSIC_WEB || statusWeb || {}, panelPort = String(web.panel_port || 18080);
  if (location.port !== panelPort) return location.origin;
  return `${location.protocol}//${location.hostname}:${location.protocol === 'https:' ? (web.https_port || 5667) : (web.http_port || 5666)}`;
}

document.addEventListener('change', async (e) => {
  if (e.target.matches?.('[data-instant-cfg]')) { saveInstantConfig(e.target); return; }
  if (e.target.matches?.('.fn-feature-drawer [data-fk]')) { e.target.dataset.draft = '1'; setDrawerDirty(e.target.closest('.fn-feature-drawer'), true); }
  const toggle = e.target.closest('[data-act="toggle"]');
  if (!toggle) return;
  const pid = toggle.dataset.id, wantEnable = toggle.checked, confirmRule = FEATURE_UI[pid]?.confirmToggle;
  if (confirmRule) {
    const promptOpts = typeof confirmRule === 'function' ? confirmRule(wantEnable) : (wantEnable
      ? { title: '净化歌手列表', desc: '将全库曲目的歌手对齐为专辑艺术家，重写歌手关联。', list: ['合唱 / 客串歌手 → 统一归入对应专辑的主艺术家', '没有独立专辑的客串歌手 → 从歌手列表移除'], note: '执行前会逐行记录原始关联，关闭开关即可还原。', danger: true, confirmText: '开始净化' }
      : { title: '还原原始歌手', desc: '按净化时的逐行记录还原曲目与歌手的关联。', note: '净化后又被修改过的数据会保留并提示，不会强行覆盖。', confirmText: '还原' });
    if (promptOpts && !await askConfirm(promptOpts)) { toggle.checked = !wantEnable; return; }
  }
  toggle.disabled = true;
  try {
    const r = await api(`/api/patches/${pid}/${wantEnable ? 'enable' : 'disable'}`, { method: 'POST', body: {} });
    if (!r.ok && !wantEnable && pid === 'music-artist-align') {
      toggle.checked = true;
      const forceClose = await askConfirm({
        title: '部分条目还原受阻，是否强制关闭？',
        desc: r.message || '部分曲目在净化后被外部修改，无法按原记录自动还原。',
        note: '选择「保留现状并关闭」将仅清理剩余净化记录并关闭开关，不会覆盖当前已修改的曲目。',
        danger: true, confirmText: '保留现状并关闭',
      });
      if (forceClose) {
        const rf = await api(`/api/patches/${pid}/disable`, { method: 'POST', body: { force: true } });
        toast(rf.ok ? `已停用：${rf.message || '完成'}` : `停用失败：${rf.message || ''}`, rf.ok ? 'ok' : 'err');
        if (rf.ok) toggle.checked = false;
      }
      await loadPatches();
      return;
    }
    toast(r.ok ? `${wantEnable ? '已启用' : '已停用'}：${r.message || (wantEnable ? '生效' : '完成')}` : `${wantEnable ? '启用' : '停用'}失败：${r.message || ''}`, r.ok ? 'ok' : 'err');
    if (!r.ok) toggle.checked = !wantEnable;
    await loadPatches();
  } catch (err) { toast('操作失败：' + err, 'err'); toggle.checked = !wantEnable; } finally { toggle.disabled = false; }
});

async function enableRecommended(btn) {
  await runBtnAction(btn, async () => {
    try {
      const res = await api('/api/patches/enable-recommended', { method: 'POST', body: {} });
      if (res.ok && res.results) {
        let count = 0;
        for (const item of res.results) {
          if (item.ok) { count++; toast(`[推荐] ${item.name}：${item.message}`, 'ok'); }
          else toast(`[推荐] ${item.name} 失败：${item.message}`, 'err');
        }
        toast(`推荐功能处理完毕，已生效 ${count} 项`, 'ok');
      } else toast('一键开启推荐功能未成功：' + (res.error || '未知错误'), 'err');
      await loadPatches();
    } catch (e) { toast('请求失败：' + e, 'err'); }
  });
}

$('#refresh').onclick = async () => {
  const btn = $('#refresh');
  if (btn.disabled) return;
  btn.disabled = true; btn.classList.add('is-spinning');
  try {
    embyStatusCache = null;
    const tasks = [loadPatches(), loadBackups(), loadEnv()];
    if (currentView === 'group:docker') tasks.push(ensureIconWorkbench().activate({ refreshActiveTab: true, refreshUsed: true }));
    await Promise.all(tasks); toast('已刷新最新状态', 'ok');
  } catch (err) { toast('刷新失败：' + err.message, 'err'); } finally { btn.disabled = false; btn.classList.remove('is-spinning'); }
};

$('#discard-config').onclick = () => { renderConfigForm(); toast('已放弃未保存的修改'); };
$('#save-config').onclick = async () => {
  const btn = $('#save-config'), label = btn.querySelector('span') || btn, original = label.textContent;
  btn.disabled = true; label.textContent = '正在保存…';
  try {
    const data = collectConfigFromTabs();
    const changedKeys = Object.keys(data).filter(k => SECRET_FIELDS.has(k) || JSON.stringify(data[k]) !== JSON.stringify(CONFIG[k]));
    const affectedIds = new Set();
    for (const k of changedKeys) (CONFIG_PATCH_DEPS[k] || []).forEach(id => affectedIds.add(id));
    const r = await api('/api/config', { method: 'POST', body: data });
    if (r.ok) {
      CONFIG = r.config || CONFIG; embyStatusCache = null; toast('设置已保存', 'ok');
      if (r.cleared?.length) toast(`地址已变更，已清空对应凭据（${r.cleared.join('、')}），请重新填写`, 'warn');
      renderConfigForm();
      const activeInjects = PATCHES.filter(p => p.status?.enabled && affectedIds.has(p.meta.id));
      if (activeInjects.length > 0) {
        label.textContent = '同步已启用功能…'; toast('正在为相关已启用功能同步最新设置...', '');
        const failures = [];
        for (const p of activeInjects) {
          try {
            const res = await api(`/api/patches/${p.meta.id}/enable`, { method: 'POST', body: {} });
            if (!res.ok) failures.push(`${p.meta.name}：${res.message || '重新应用失败'}`);
          } catch (e) { failures.push(`${p.meta.name}：${e.message || e}`); }
        }
        await loadPatches();
        toast(failures.length ? '部分功能重新应用失败：' + failures.join('；') : '相关功能已自动重新应用', failures.length ? 'err' : 'ok');
      } else await loadPatches();
    } else toast('保存失败：' + (r.error || '未知错误'), 'err');
  } catch (err) { toast('保存发生异常：' + (err.message || err), 'err'); } finally { btn.disabled = false; label.textContent = original; }
};

$('#rollback-all').onclick = async () => {
  if (!await askConfirm({ title: '回滚全部补丁', desc: '所有被补丁修改过的文件都会精确还原到修改前的状态。', list: ['页面增强与系统文件改动 → 还原到修改前', '影视、音乐页面里新增的按钮会消失'], note: '已同步到影视或音乐里的图片不会因此恢复，需要在那里手动改回。', danger: true, confirmText: '全部还原' })) return;
  await runBtnAction($('#rollback-all'), async () => {
    try {
      const r = await api('/api/rollback-all', { method: 'POST', body: {} }), results = r.results || [];
      const skipped = results.reduce((s, x) => s + (x.skipped?.length || 0), 0);
      const errors = results.reduce((s, x) => s + (x.errors?.length || 0), 0) + (r.disabled || []).filter(x => !x.ok).length;
      toast(`回滚${skipped || errors || !r.ok ? '部分完成' : '完成'}：${results.length} 个补丁，跳过 ${skipped}，失败 ${errors}`, skipped || errors || !r.ok ? 'err' : 'ok');
      await Promise.all([loadPatches(), loadBackups()]);
    } catch (err) { toast('全部回滚失败：' + err.message, 'err'); }
  });
};

function bindConnTest(btnSel, resultSel, url, name) {
  const btn = $(btnSel), out = $(resultSel), label = btn.textContent;
  btn.onclick = async () => {
    btn.disabled = true; btn.textContent = '测试中…'; out.className = 'test-result'; out.textContent = '';
    try {
      const r = await api(url, { method: 'POST', body: collectConfigFromTabs() });
      const msg = r.message || r.error || (r.ok ? '连接成功' : '连接失败');
      out.className = 'test-result ' + (r.ok ? 'ok' : 'err'); out.textContent = (r.ok ? '✓ ' : '✕ ') + msg;
      toast(`${name}：${msg}`, r.ok ? 'ok' : 'err');
    } catch (err) { out.className = 'test-result err'; out.textContent = '✕ ' + err.message; toast(`${name} 测试失败：${err.message}`, 'err'); }
    finally { btn.disabled = false; btn.textContent = label; }
  };
}
bindConnTest('#test-emby', '#test-emby-result', '/api/test/emby', 'Emby');
bindConnTest('#test-media', '#test-media-result', '/api/test/media', '飞牛影视');

$('#load-logs').onclick = () => loadLogs().catch(err => toast('加载日志失败：' + err.message, 'err'));
$('#log-type').onchange = () => loadLogs().catch(err => toast('加载日志失败：' + err.message, 'err'));
$('#log-filters').onclick = (e) => {
  const chip = e.target.closest('.log-chip');
  if (!chip) return;
  document.querySelectorAll('#log-filters .log-chip').forEach(c => c.classList.toggle('active', c === chip));
  $('#log-view').dataset.filter = chip.dataset.level || '';
  renderLogs(lastLogLines);
};
const logQuery = $('#log-q'), applyLogQuery = (v) => { $('#log-view').dataset.q = v; renderLogs(lastLogLines); };
logQuery.oninput = (e) => applyLogQuery(e.target.value);
$('#log-q-clear').onclick = () => { logQuery.value = ''; applyLogQuery(''); logQuery.focus(); };
