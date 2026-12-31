const NAV_GROUPS = [
  { id: 'media', icon: 'film', label: '影视' },
  { id: 'music', icon: 'music', label: '音乐' },
  { id: 'docker', icon: 'docker', label: '图标' },
];
const KNOWN_GROUPS = {
  'hide-no-avatar-actors': 'media', 'emby-poster-sync': 'media', 'library-cover-sync': 'media', 'poster-search-all-langs': 'media',
  'music-artist-cover': 'music', 'music-metadata-sync': 'music', 'music-artist-align': 'music', 'music-auto-refresh': 'music',
  'docker-icon-manager': 'docker', 'fnos-app-icons': 'docker', 'compose-icons': 'docker',
};
const patchGroupOf = (p) => p.meta.group || KNOWN_GROUPS[p.meta.id] || 'other';
const visiblePatches = () => PATCHES.filter(p => !p.meta.hidden);
let NAV = [];
const VIEW_KEY = 'fntools.view';
let currentView = (() => { try { return localStorage.getItem(VIEW_KEY) || 'home'; } catch (_) { return 'home'; } })();
let activeDrawerPatchId = null, activeDrawerClose = null;
const groupItems = (id) => visiblePatches().filter(p => patchGroupOf(p) === id || (id === 'other' && !NAV_GROUPS.some(g => g.id === patchGroupOf(p))));

const SECRET_FIELDS = new Set(['emby_token', 'media_token', 'tmdb_token', 'fanart_token', 'webhook_token']);
const CONFIG_PATCH_DEPS = {
  emby_url: ['emby-poster-sync', 'library-cover-sync'], emby_token: ['emby-poster-sync', 'library-cover-sync'],
  media_base: ['emby-poster-sync', 'library-cover-sync'], media_token: ['emby-poster-sync', 'library-cover-sync'],
  image_types: ['emby-poster-sync'], poll_interval: ['emby-poster-sync'], library_cover_interval: ['library-cover-sync'],
  filter_crew: ['hide-no-avatar-actors'], tmdb_token: ['poster-search-all-langs'], tmdb_proxy_url: ['poster-search-all-langs'],
  fanart_token: ['poster-search-all-langs'], fanart_proxy_url: ['poster-search-all-langs'], poster_proxy_url: ['poster-search-all-langs'],
  inject_web_button: ['music-artist-cover'], save_local_artist_jpg: ['music-artist-cover'], sync_local_album_covers: ['music-artist-cover'],
  fold_combo_album_artists: ['music-artist-align'], music_auto_refresh_interval: ['music-auto-refresh'], icon_local_dir: ['docker-icon-manager'], icon_cache_dir: ['docker-icon-manager'],
};

const FEATURE_UI = {
  'hide-no-avatar-actors': { icon: 'userX', tone: 'indigo', settings: [{ k: 'filter_crew', label: '同时隐藏无头像幕后人员', desc: '开启后同步隐藏导演、编剧等；关闭则仅隐藏演员', type: 'bool' }], note: '切换后刷新飞牛影视页面生效。' },
  'emby-poster-sync': {
    icon: 'refresh', tone: 'blue', title: 'Emby 海报同步', short: 'Emby 海报', needsEnabled: true, primary: { act: 'poll', label: '扫描变更' },
    ops: [{ act: 'poll', label: '扫描变更' }, { act: 'poll-force', label: '全量重新同步' }, { act: 'diagnose', label: '匹配诊断' }, { act: 'poster-exceptions', label: '同步异常清单', readOnly: true }, { act: 'poster-unlock', label: '解除海报锁定' }],
    settings: [{ k: 'poll_interval', label: '轮询间隔（秒，0 为关闭）', type: 'number' }, { k: 'image_types', label: '同步的图片类型', type: 'array', placeholder: 'Primary,Backdrop,Logo' }],
    note: 'Emby 连接在「设置」中配置。',
  },
  'library-cover-sync': {
    icon: 'image', tone: 'emerald', title: '媒体库封面同步', short: '媒体库封面', needsEnabled: true, primary: { act: 'libcover-sync', label: '立即同步' },
    ops: [{ act: 'libcover-sync', label: '立即同步' }, { act: 'libcover-plan', label: '预览匹配' }, { act: 'libcover-restore', label: '还原默认封面' }],
    settings: [{ k: 'library_cover_interval', label: '检查间隔（秒，0 为关闭）', type: 'number' }],
    note: 'Emby 连接在「设置」中配置；停用保留已有封面。',
  },
  'poster-search-all-langs': { icon: 'image', tone: 'teal', title: '多源海报搜索', note: 'TMDB / Fanart 密钥与代理在「设置」中配置；开启后刷新飞牛影视页面生效。' },
  'music-artist-cover': {
    icon: 'portrait', tone: 'blue', short: '歌手封面',
    primary: (p) => { const n = p.status?.details?.stats?.has_local || 0; return n ? { act: 'music-import-local', label: `导入 ${n} 位本地封面`, shortLabel: `导入 ${n} 位` } : null; },
    ops: [
      { act: 'music-import-local', label: '导入歌手封面' }, { act: 'music-force-refresh', label: '重导歌手封面' },
      { act: 'music-import-album-covers', label: '导入专辑封面' }, { act: 'music-force-album-covers', label: '重导专辑封面' },
      { act: 'music-open-web', label: '打开飞牛音乐' },
    ],
    settings: [
      { k: 'inject_web_button', label: '歌手页显示换封面按钮', desc: '在飞牛音乐歌手详情页注入在线换图入口', type: 'bool' },
      { k: 'save_local_artist_jpg', label: '在线换图写回 artist.jpg', desc: '关闭时仅写入飞牛封面库，不改动音乐目录', type: 'bool' },
      { k: 'sync_local_album_covers', label: '自动刷新时同步专辑封面', desc: '仅处理独占专辑目录，自动跳过共享目录', type: 'bool' },
    ],
    note: '歌手封面仅读取 artist.*；专辑封面仅导入独占目录，自动跳过共享目录。',
  },
  'music-metadata-sync': {
    icon: 'tag', tone: 'teal', short: '曲目信息', primary: { act: 'music-metadata-drift', label: '检测差异' },
    ops: [{ act: 'music-metadata-drift', label: '检测元数据差异' }, { act: 'music-fill-missing-years', label: '补齐空缺年份' }, { act: 'music-album-maintenance', label: '整理重复专辑' }, { act: 'lyrics-import-candidates', label: '本地歌词待导入', readOnly: true }],
    note: '开关控制扫描后自动补年份，其余工具随时可用。',
  },
  'music-auto-refresh': {
    icon: 'refresh', tone: 'indigo', settings: [{ k: 'music_auto_refresh_interval', label: '检测间隔（秒，默认 300）', type: 'number', min: 30 }],
    note: '按间隔检测曲库变化，自动刷新标签、补齐年份并整理重复专辑。',
  },
  'music-artist-align': {
    icon: 'users', tone: 'amber', short: '歌手净化', tag: { cls: 'warn', text: '改数据库' }, confirmToggle: true,
    primary: (p) => {
      const a = p.status?.details?.align;
      return p.status?.enabled && ((a?.guest_artists_count || 0) > 0 || (a?.pending_tracks_count || 0) > 0 || (a?.fold_combo_enabled && (a?.combo_artists_count || 0) > 0))
        ? { act: 'music-align-now', label: '立即再净化' } : null;
    },
    ops: [{ act: 'music-align-now', label: '立即增量净化' }, { act: 'music-combo-preview', label: '预览合体歌手归并', readOnly: true }],
    settings: [{ k: 'fold_combo_album_artists', label: '合体专辑艺术家归并', desc: '将合体名归并到首位主歌手，自动保护常见乐队名', type: 'bool' }],
    note: '开启合体归并前可先预览清单，关闭总开关即可完整还原。',
  },
  'docker-icon-manager': {
    icon: 'docker', tone: 'blue', title: '镜像与容器图标', needsEnabled: true, primary: { act: 'docker-manage', label: '管理图标' },
    ops: [{ act: 'docker-manage', label: '管理图标' }, { act: 'docker-auto', label: '自动匹配' }, { act: 'docker-cache-all', label: '下载图标库' }],
    settings: [
      { k: 'icon_local_dir', label: '自备图标目录', type: 'text', placeholder: '留空用数据目录 icons-local' },
      { k: 'icon_cache_dir', label: '下载缓存目录', type: 'text', placeholder: '留空用数据目录 icon-cache' },
    ],
    note: '镜像换图后，容器与 Compose 自动复用；也可按容器单独覆盖。',
  },
  'fnos-app-icons': {
    icon: 'image', tone: 'emerald', needsEnabled: true, primary: { act: 'appicon-manage', label: '管理图标' },
    ops: [{ act: 'appicon-manage', label: '管理图标' }],
    note: '只读挂载生效，飞牛大版本升级前建议先关闭。',
  },
  'compose-icons': {
    icon: 'box', tone: 'indigo', needsEnabled: true, primary: { act: 'compose-manage', label: '管理图标' },
    ops: [{ act: 'compose-manage', label: '管理图标' }],
    note: '未单独设图时自动继承镜像图标；只读挂载生效，大版本升级前建议先关闭。',
  },
};

const isExperimentalPatch = (p) => {
  const level = p.status?.details?.support_level;
  return level === 'supported' ? false : (level === 'experimental' || level === 'blocked' || Boolean(FEATURE_UI[p.meta.id]?.experimental));
};
const patchEnabled = (p) => Boolean(p.state?.enabled || p.status?.enabled);
const patchInactive = (p) => Boolean(p.state?.enabled && !p.status?.enabled);
const REAPPLY_PATCHES = new Set(['hide-no-avatar-actors', 'poster-search-all-langs', 'music-artist-cover', 'music-metadata-sync']);
const canReapply = (p) => REAPPLY_PATCHES.has(p.meta.id) && p.status?.available && (patchInactive(p) || (patchEnabled(p) && p.status?.healthy === false));

function patchStatusText(p) {
  const st = p.status || {}, ui = FEATURE_UI[p.meta.id];
  if (patchInactive(p)) return '已开启但未生效' + (!st.available && st.message ? ' · ' + st.message : '');
  if (isExperimentalPatch(p) && !patchEnabled(p) && st.available && ui?.experimentalSummary) {
    const assigned = st.details?.assigned || 0;
    return ui.experimentalSummary + (assigned ? ` · 已记录 ${assigned} 个` : '');
  }
  return st.message || (patchEnabled(p) ? '已开启' : '未开启');
}

function rowState(p) {
  const st = p.status || {}, available = Boolean(st.available), enabled = patchEnabled(p);
  if (patchInactive(p)) return 'error';
  if (!available) return enabled ? 'error' : 'unsupported';
  if (!enabled) return 'off';
  return st.healthy === false ? 'error' : 'on';
}

function settingSwitchRow(f, pid = '') {
  const on = configEnabled(f.k), patchAttr = pid ? ` data-instant-patch="${esc(pid)}"` : '';
  return `<div class="setting-switch-row"><div class="setting-switch-row__text"><strong>${esc(f.label)}</strong>${f.desc ? `<span>${esc(f.desc)}</span>` : ''}</div><label class="switch" title="${esc(f.label)}"><input type="checkbox" data-instant-cfg="${esc(f.k)}"${patchAttr} aria-label="${esc(f.label)}"${on ? ' checked' : ''}><span class="slider"></span></label></div>`;
}

function settingField(f) {
  const v = CONFIG[f.k], label = `<span>${esc(f.label)}</span>`;
  if (f.type === 'array') {
    return `<label class="f">${label}<input data-fk="${esc(f.k)}" data-array="1" value="${esc(Array.isArray(v) ? v.join(',') : (v ?? ''))}" placeholder="${esc(f.placeholder || '')}"></label>`;
  }
  if (f.secret || SECRET_FIELDS.has(f.k)) {
    const isSet = Boolean(CONFIG[f.k + '_set']), ph = isSet ? '已配置，留空保持不变；输入新值覆盖' : (f.placeholder || '');
    return `<label class="f">${label}<div class="secret-input-wrap"><input data-fk="${esc(f.k)}" data-secret="1" data-orig-placeholder="${esc(f.placeholder || '')}" type="password" autocomplete="off" value="" placeholder="${esc(ph)}"><button type="button" class="btn btn-sm ghost${isSet ? '' : ' hidden'}" data-clear-secret="${esc(f.k)}">清除</button></div></label>`;
  }
  const range = f.min != null ? ` min="${esc(f.min)}" data-min="${esc(f.min)}"` : '';
  return `<label class="f">${label}<input data-fk="${esc(f.k)}" type="${f.type === 'number' ? 'number' : 'text'}"${range} value="${esc(v ?? '')}" placeholder="${esc(f.placeholder || '')}"></label>`;
}

function setDrawerDirty(panel, dirty) {
  panel?.querySelector('.fn-drawer-foot')?.classList.toggle('hidden', !dirty);
}

function renderFeatureDrawerContent(panel, p) {
  const drafts = new Map();
  panel.querySelectorAll('[data-fk][data-draft]').forEach(el => {
    drafts.set(el.dataset.fk, { v: el.value, c: el.dataset.cleared || '', p: el.placeholder });
  });
  const m = p.meta, st = p.status || {}, ui = FEATURE_UI[m.id] || {}, displayName = ui.title || m.name;
  const state = rowState(p), enabled = patchEnabled(p), available = Boolean(st.available), canToggle = available || enabled;
  const usable = available && (!ui.needsEnabled || st.enabled), toneAttr = ui.tone ? ` data-tone="${esc(ui.tone)}"` : '';
  const stateBadge = state === 'on' ? '<span class="badge ok">运行中</span>' : state === 'error' ? '<span class="badge err">需处理</span>' : state === 'unsupported' ? '<span class="badge warn">不支持</span>' : '<span class="badge off">未开启</span>';
  const ops = (ui.ops || []).filter(o => usable || o.readOnly);
  if (canReapply(p)) ops.push({ act: 'reapply', label: '预演并重新应用' });
  const allSettings = ui.settings || [], boolSettings = allSettings.filter(f => f.type === 'bool'), inputSettings = allSettings.filter(f => f.type !== 'bool');
  panel.innerHTML = `<div class="fn-drawer-head"><span class="feature-icon feature-icon--sm"${toneAttr}>${icon(ui.icon, 16)}</span><div class="fn-drawer-head__meta"><h3>${esc(displayName)} ${stateBadge}</h3></div><button type="button" class="btn btn-sm ghost icon-only" data-drawer-close aria-label="关闭">✕</button></div><div class="fn-drawer-body"><div class="fn-drawer-master" data-state="${state}"><div class="fn-drawer-master__text"><strong>启用此功能</strong><span>${esc(patchStatusText(p))}</span></div><label class="switch" title="${enabled ? '点击关闭' : (canToggle ? '点击开启' : '当前环境不支持')}"><input type="checkbox" data-act="toggle" data-id="${esc(m.id)}" aria-label="${esc(displayName)}"${enabled ? ' checked' : ''}${canToggle ? '' : ' disabled'}><span class="slider"></span></label></div><div class="patch-desc">${esc(m.desc)}</div>${ui.warning ? `<div class="feature-callout"><b>⚠ 说明</b><span>${esc(ui.warning)}</span></div>` : ''}${ops.length ? `<div class="detail-section"><div class="detail-title">快捷操作</div><div class="detail-ops">${ops.map(o => `<button type="button" class="btn btn-sm" data-act="${esc(o.act)}" data-id="${esc(m.id)}">${esc(o.label)}</button>`).join('')}</div></div>` : ''}${boolSettings.length ? `<div class="detail-section"><div class="detail-title">开关选项</div><div class="setting-switch-list">${boolSettings.map(f => settingSwitchRow(f, m.id)).join('')}</div></div>` : ''}${inputSettings.length ? `<div class="detail-section"><div class="detail-title">参数配置</div><div class="detail-form">${inputSettings.map(settingField).join('')}</div></div>` : ''}${ui.note ? `<div class="detail-note">${esc(ui.note)}${ui.note.includes('「设置」') ? ' <a href="#" data-nav-link="config">前往设置</a>' : ''}</div>` : ''}</div>${inputSettings.length ? `<div class="fn-drawer-foot hidden"><span class="fn-drawer-foot__hint">有未保存的参数</span><button type="button" class="btn btn-sm ghost" data-act="discard-feature" data-id="${esc(m.id)}">放弃</button><button type="button" class="btn btn-sm primary" data-act="save-feature" data-id="${esc(m.id)}">保存参数</button></div>` : ''}`;
  let hasDraft = false;
  panel.querySelectorAll('[data-fk]').forEach(el => {
    const d = drafts.get(el.dataset.fk);
    if (!d) return;
    hasDraft = true; el.value = d.v; el.dataset.draft = '1';
    if (!d.c) return;
    el.dataset.cleared = d.c; el.placeholder = d.p;
    el.closest('.secret-input-wrap')?.querySelector('[data-clear-secret]')?.classList.add('hidden');
  });
  setDrawerDirty(panel, hasDraft);
}

function closeFeatureDrawer() {
  if (activeDrawerClose) activeDrawerClose();
}

function openFeatureDrawer(patchId) {
  const p = PATCHES.find(x => x.meta.id === patchId);
  if (!p) return;
  if (activeDrawerClose) activeDrawerClose();
  const ui = FEATURE_UI[patchId] || {}, scrim = mkEl('div', 'fn-drawer-scrim'), panel = mkEl('div', 'card fn-feature-drawer');
  panel.dataset.feature = patchId;
  renderFeatureDrawerContent(panel, p);
  scrim.appendChild(panel);
  activeDrawerPatchId = patchId;
  document.querySelectorAll('#patch-list .feature-row').forEach(el => el.classList.toggle('is-open', el.dataset.feature === patchId));
  const close = attachModalBehavior(scrim, {
    label: ui.title || p.meta.name,
    onClose: () => {
      activeDrawerPatchId = null; activeDrawerClose = null;
      document.querySelectorAll('#patch-list .feature-row.is-open').forEach(el => el.classList.remove('is-open'));
    },
  });
  activeDrawerClose = close;
  panel.addEventListener('click', (e) => { if (e.target.closest('[data-drawer-close]')) close(); });
}

function refreshOpenFeatureDrawer() {
  if (!activeDrawerPatchId) return;
  const panel = document.querySelector('.fn-feature-drawer'), p = PATCHES.find(x => x.meta.id === activeDrawerPatchId);
  if (!panel || !p) { closeFeatureDrawer(); return; }
  renderFeatureDrawerContent(panel, p);
}

async function saveInstantConfig(cb) {
  const key = cb.dataset.instantCfg, pid = cb.dataset.instantPatch || '', want = cb.checked;
  if (!key) return;
  cb.disabled = true;
  try {
    const r = await api('/api/config', { method: 'POST', body: { [key]: want } });
    if (!r.ok || (Array.isArray(r.ignored) && r.ignored.includes(key))) throw new Error(r.error || '配置项未被服务端接受');
    CONFIG = r.config || { ...CONFIG, [key]: want };
    const depIds = pid ? [pid] : (CONFIG_PATCH_DEPS[key] || []);
    const activeDeps = PATCHES.filter(p => p.status?.enabled && depIds.includes(p.meta.id));
    for (const p of activeDeps) {
      const res = await api(`/api/patches/${encodeURIComponent(p.meta.id)}/enable`, { method: 'POST', body: {} });
      if (!res.ok) throw new Error(res.message || `重新应用 ${p.meta.name} 失败`);
    }
    toast('设置已生效', 'ok');
    if (activeDeps.length) await loadPatches();
  } catch (err) {
    cb.checked = !want;
    toast('保存失败：' + (err.message || err), 'err');
  } finally { cb.disabled = false; }
}

function featureRow(p) {
  const m = p.meta, st = p.status || {}, ui = FEATURE_UI[m.id] || {}, displayName = ui.title || m.name;
  const state = rowState(p), enabled = patchEnabled(p), available = Boolean(st.available), canToggle = available || enabled;
  const usable = available && (!ui.needsEnabled || st.enabled);
  const primary = usable ? (typeof ui.primary === 'function' ? ui.primary(p) : ui.primary) : null;
  const open = activeDrawerPatchId === m.id, exp = isExperimentalPatch(p), tags = [];
  if (ui.tag) tags.push(`<span class="feature-tag ${ui.tag.cls}">${esc(ui.tag.text)}</span>`);
  if (!enabled && m.default_enabled && available && !exp) tags.push('<span class="feature-tag rec">推荐</span>');
  if (exp) tags.push('<span class="feature-tag warn">不建议</span>');
  if (state === 'error') tags.push('<span class="feature-tag err">需处理</span>');
  if (state === 'unsupported') tags.push('<span class="feature-tag warn">环境不支持</span>');
  const status = patchStatusText(p), toneAttr = ui.tone ? ` data-tone="${esc(ui.tone)}"` : '';
  return `<div class="feature-row${open ? ' is-open' : ''}" data-feature="${esc(m.id)}" data-state="${state}"><div class="feature-head"><span class="feature-icon"${toneAttr}>${icon(ui.icon)}</span><div class="feature-main"><div class="feature-name">${esc(displayName)}${tags.join('')}</div><div class="feature-status" title="${esc(status)}">${esc(status)}</div></div>${primary ? `<button type="button" class="btn btn-sm" data-act="${esc(primary.act)}" data-id="${esc(m.id)}">${esc(primary.label)}</button>` : ''}<label class="switch" title="${enabled ? '点击关闭' : (canToggle ? '点击开启' : '当前环境不支持')}"><input type="checkbox" data-act="toggle" data-id="${esc(m.id)}" aria-label="${esc(displayName)}"${enabled ? ' checked' : ''}${canToggle ? '' : ' disabled'}><span class="slider"></span></label><button type="button" class="feature-chevron" data-open-drawer="${esc(m.id)}" title="查看详情与配置" aria-label="打开${esc(displayName)}详情与配置">${icon('chevronRight', 16)}</button></div></div>`;
}

function renderNav() {
  const vis = visiblePatches();
  NAV = NAV_GROUPS.filter(g => vis.some(p => patchGroupOf(p) === g.id));
  if (vis.some(p => !NAV_GROUPS.some(g => g.id === patchGroupOf(p)))) NAV.push({ id: 'other', icon: 'box', label: '其他' });
  $('#nav-groups').innerHTML = NAV.map(g => {
    const items = groupItems(g.id), on = items.filter(patchEnabled).length, broken = items.filter(p => rowState(p) === 'error').length;
    const badge = broken ? `<span class="nav-dot" data-s="err" title="${broken} 项功能需处理" role="img" aria-label="${broken} 项功能需处理"></span>` : `<span class="nav-count">${on}/${items.length}</span>`;
    const view = 'group:' + g.id;
    return `<button type="button" class="nav-item" data-nav="${esc(view)}"${currentView === view ? ' aria-current="page"' : ''} title="${esc(g.label)}（${on}/${items.length} 项已开启）">${icon(g.icon)}<span>${esc(g.label)}</span>${badge}</button>`;
  }).join('');
}

function renderPatchGroup() {
  const id = currentView.startsWith('group:') ? currentView.slice(6) : '', g = NAV.find(x => x.id === id) || NAV[0];
  if (!g) {
    $('#page-title').textContent = '功能'; $('#page-sub').textContent = '';
    $('#patch-list').innerHTML = '<div class="card">暂无可用功能</div>'; return;
  }
  const items = groupItems(g.id), on = items.filter(patchEnabled).length, vis = visiblePatches();
  $('#page-title').textContent = g.label;
  $('#page-sub').textContent = `${items.length} 项功能 · ${on} 项已开启`;
  $('#recommend-banner').classList.toggle('hidden', !(!vis.some(patchEnabled) && vis.some(p => p.meta.default_enabled && p.status?.available)));
  const main = items.filter(p => !isExperimentalPatch(p)), exp = items.filter(isExperimentalPatch);
  const list = (xs) => `<div class="feature-list panel">${xs.map(featureRow).join('')}</div>`;
  const mediaTool = g.id === 'media'
    ? `<div class="list-section">实用工具</div><div class="feature-list panel"><div class="feature-row feature-row--tool" data-act="video-nfo"><div class="feature-head"><span class="feature-icon" data-tone="indigo">${icon('fileText')}</span><div class="feature-main"><div class="feature-name">生成影视 NFO</div><div class="feature-status">为录像、自拍等无法刮削的视频生成本地 NFO 文件</div></div><button type="button" class="btn btn-sm" data-act="video-nfo">生成 NFO</button><span class="feature-chevron" aria-hidden="true">${icon('chevronRight', 16)}</span></div></div></div>`
    : '';
  $('#patch-list').innerHTML = (main.length ? list(main) : '') + mediaTool + (exp.length ? `<div class="list-section">实验性 <span class="feature-tag warn">${exp.length}</span><span class="list-section-hint">当前飞牛版本下不生效，建议保持关闭</span></div>${list(exp)}` : '');
}
