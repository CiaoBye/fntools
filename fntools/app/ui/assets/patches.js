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
const openRows = new Set();
let pendingRowFocus = null;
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
  'hide-no-avatar-actors': { icon: 'userX', tone: 'indigo', settings: [{ k: 'filter_crew', label: '无头像的幕后人员', type: 'bool', on: '同时隐藏', off: '保留（只隐藏演员）' }] },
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
    note: '按库名同步 Emby 封面，连接在「设置」中配置；停用保留已有封面。',
  },
  'poster-search-all-langs': { icon: 'image', tone: 'teal', title: '多源海报搜索', note: '支持飞牛原生、TMDB 与 Fanart 三源切换，密钥与代理在「设置」中配置。' },
  'music-artist-cover': {
    icon: 'portrait', tone: 'blue', short: '歌手封面',
    primary: (p) => { const n = p.status?.details?.stats?.has_local || 0; return n ? { act: 'music-import-local', label: `导入 ${n} 位本地封面`, shortLabel: `导入 ${n} 位` } : null; },
    ops: [
      { act: 'music-import-local', label: '导入歌手封面' }, { act: 'music-force-refresh', label: '重导歌手封面' },
      { act: 'music-import-album-covers', label: '导入专辑封面' }, { act: 'music-force-album-covers', label: '重导专辑封面' },
      { act: 'music-open-web', label: '打开飞牛音乐' },
    ],
    settings: [
      { k: 'inject_web_button', label: '歌手页换封面按钮', type: 'bool', on: '显示', off: '不显示' },
      { k: 'save_local_artist_jpg', label: '在线换图写回 artist.jpg', type: 'bool', on: '写回歌手目录', off: '只写飞牛封面库' },
      { k: 'sync_local_album_covers', label: '自动刷新时同步专辑封面', type: 'bool', on: '自动同步（仅独占目录）', off: '仅手动导入' },
    ],
    note: '歌手封面仅识别 artist.*，不会误读专辑封面；专辑封面优先导入独占目录的 cover / folder 图片，自动跳过共享目录。',
  },
  'music-metadata-sync': {
    icon: 'tag', tone: 'teal', short: '曲目信息', primary: { act: 'music-metadata-drift', label: '检测差异' },
    ops: [{ act: 'music-metadata-drift', label: '检测元数据差异' }, { act: 'music-fill-missing-years', label: '补齐空缺年份' }, { act: 'music-album-maintenance', label: '整理重复专辑' }, { act: 'lyrics-import-candidates', label: '本地歌词待导入', readOnly: true }],
    note: '开关控制扫描后自动补年份；差异检测、专辑整理与手动补齐随时可用。',
  },
  'music-auto-refresh': {
    icon: 'refresh', tone: 'indigo', settings: [{ k: 'music_auto_refresh_interval', label: '检测间隔（秒，默认 300）', type: 'number', min: 30 }],
    note: '按设定间隔检测曲库变更，自动刷新标签、补齐年份并合并重复专辑。',
  },
  'music-artist-align': {
    icon: 'users', tone: 'amber', short: '歌手净化', tag: { cls: 'warn', text: '改数据库' }, confirmToggle: true,
    primary: (p) => {
      const a = p.status?.details?.align;
      return p.status?.enabled && ((a?.guest_artists_count || 0) > 0 || (a?.pending_tracks_count || 0) > 0 || (a?.fold_combo_enabled && (a?.combo_artists_count || 0) > 0))
        ? { act: 'music-align-now', label: '立即再净化' } : null;
    },
    ops: [{ act: 'music-align-now', label: '立即增量净化' }, { act: 'music-combo-preview', label: '预览合体歌手归并', readOnly: true }],
    settings: [{ k: 'fold_combo_album_artists', label: '合体专辑艺术家归并', type: 'bool', on: '归并到首位主歌手', off: '保留原样（默认）' }],
    note: '默认仅净化合唱客串歌手；开启合体归并前可先预览清单（自动保护乐队名），关闭总开关即可完整还原。',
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
  let msg = st.message || (patchEnabled(p) ? '已开启' : '未开启');
  const cCustom = st.details?.container_customized_count;
  if (p.meta.id === 'docker-icon-manager' && cCustom > 0 && !msg.includes('容器独立')) msg += ` · 容器独立 ${cCustom} 个`;
  return msg;
}

function rowState(p) {
  const st = p.status || {}, available = Boolean(st.available), enabled = patchEnabled(p);
  if (patchInactive(p)) return 'error';
  if (!available) return enabled ? 'error' : 'unsupported';
  if (!enabled) return 'off';
  return st.healthy === false ? 'error' : 'on';
}

function settingField(f) {
  const v = CONFIG[f.k], label = `<span>${esc(f.label)}</span>`;
  if (f.type === 'bool') {
    const on = v === true || v === 'true';
    return `<label class="f">${label}<select data-fk="${esc(f.k)}" data-bool="1"><option value="true"${on ? ' selected' : ''}>${esc(f.on)}</option><option value="false"${on ? '' : ' selected'}>${esc(f.off)}</option></select></label>`;
  }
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

function featureDetail(p, ui, usable) {
  const m = p.meta, st = p.status || {}, ops = (ui.ops || []).filter(o => usable || o.readOnly), settings = ui.settings || [];
  if (canReapply(p)) ops.push({ act: 'reapply', label: '预演并重新应用' });
  return `<div class="feature-detail"><div class="patch-desc">${esc(m.desc)}</div>${(st.message || '').length > 40 ? `<div class="detail-status">${esc(st.message)}</div>` : ''}${ui.warning ? `<div class="feature-callout"><b>⚠ 说明</b><span>${esc(ui.warning)}</span></div>` : ''}${ops.length ? `<div class="detail-section"><div class="detail-title">操作</div><div class="detail-ops">${ops.map(o => `<button class="btn btn-sm" data-act="${esc(o.act)}" data-id="${esc(m.id)}">${esc(o.label)}</button>`).join('')}</div></div>` : ''}${settings.length ? `<div class="detail-section"><div class="detail-title">设置</div><div class="detail-form">${settings.map(settingField).join('')}</div><div class="detail-foot"><button class="btn btn-sm primary-ghost" data-act="save-feature" data-id="${esc(m.id)}">保存设置</button></div></div>` : ''}${ui.note ? `<div class="detail-section muted">${esc(ui.note)}${ui.note.includes('「设置」') ? ' <a href="#" data-nav-link="config">前往设置</a>' : ''}</div>` : ''}</div>`;
}

function featureRow(p) {
  const m = p.meta, st = p.status || {}, ui = FEATURE_UI[m.id] || {}, displayName = ui.title || m.name;
  const state = rowState(p), enabled = patchEnabled(p), available = Boolean(st.available), canToggle = available || enabled;
  const usable = available && (!ui.needsEnabled || st.enabled);
  const primary = usable ? (typeof ui.primary === 'function' ? ui.primary(p) : ui.primary) : null;
  const open = openRows.has(m.id), exp = isExperimentalPatch(p), tags = [];
  if (ui.tag) tags.push(`<span class="feature-tag ${ui.tag.cls}">${esc(ui.tag.text)}</span>`);
  if (!enabled && m.default_enabled && available && !exp) tags.push('<span class="feature-tag rec">推荐</span>');
  if (exp) tags.push('<span class="feature-tag warn">不建议</span>');
  if (state === 'error') tags.push('<span class="feature-tag err">需处理</span>');
  if (state === 'unsupported') tags.push('<span class="feature-tag warn">环境不支持</span>');
  const status = patchStatusText(p);
  const toneAttr = ui.tone ? ` data-tone="${esc(ui.tone)}"` : '';
  return `<div class="feature-row${open ? ' is-open' : ''}" data-feature="${esc(m.id)}" data-state="${state}"><div class="feature-head"><span class="feature-icon"${toneAttr}>${icon(ui.icon)}</span><div class="feature-main"><div class="feature-name">${esc(displayName)}${tags.join('')}</div><div class="feature-status" title="${esc(status)}">${esc(status)}</div></div>${primary ? `<button class="btn btn-sm" data-act="${esc(primary.act)}" data-id="${esc(m.id)}">${esc(primary.label)}</button>` : ''}<label class="switch" title="${enabled ? '点击关闭' : (canToggle ? '点击开启' : '当前环境不支持')}"><input type="checkbox" data-act="toggle" data-id="${esc(m.id)}" aria-label="${esc(displayName)}"${enabled ? ' checked' : ''}${canToggle ? '' : ' disabled'}><span class="slider"></span></label><button type="button" class="feature-chevron" data-expand="${esc(m.id)}" aria-expanded="${open}" aria-label="${open ? '收起' : '展开'}${esc(displayName)}">${icon('chevron', 16)}</button></div>${open ? featureDetail(p, ui, usable) : ''}</div>`;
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

function preserveRowState(render) {
  const drafts = new Map(), focus = pendingRowFocus;
  pendingRowFocus = null;
  document.querySelectorAll('#patch-list .feature-row.is-open [data-fk][data-draft]').forEach(el => {
    drafts.set(`${el.closest('.feature-row').dataset.feature}|${el.dataset.fk}`, { v: el.value, c: el.dataset.cleared || '', p: el.placeholder });
  });
  render();
  document.querySelectorAll('#patch-list .feature-row.is-open [data-fk]').forEach(el => {
    const d = drafts.get(`${el.closest('.feature-row').dataset.feature}|${el.dataset.fk}`);
    if (!d) return;
    el.value = d.v; el.dataset.draft = '1';
    if (!d.c) return;
    el.dataset.cleared = d.c; el.placeholder = d.p;
    el.closest('.secret-input-wrap')?.querySelector('[data-clear-secret]')?.classList.add('hidden');
  });
  const next = focus && document.querySelector(`#patch-list [data-feature="${focus.id}"]`);
  (focus?.act ? next?.querySelector(`[data-act="${focus.act}"]`) : next?.querySelector(`[data-fk="${focus.fk}"]`))?.focus();
}

function renderPatchGroup() {
  const id = currentView.startsWith('group:') ? currentView.slice(6) : '', g = NAV.find(x => x.id === id) || NAV[0];
  $('#btn-video-nfo').classList.toggle('hidden', g?.id !== 'media');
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
  preserveRowState(() => { $('#patch-list').innerHTML = (main.length ? list(main) : '') + (exp.length ? `<div class="list-section">实验性 <span class="feature-tag warn">${exp.length}</span><span class="list-section-hint">当前飞牛版本下不生效，建议保持关闭</span></div>${list(exp)}` : ''); });
}
document.addEventListener('focusin', (e) => {
  const row = e.target.closest?.('#patch-list .feature-row');
  pendingRowFocus = row ? { id: row.dataset.feature, act: e.target.dataset.act || '', fk: e.target.dataset.fk || '' } : null;
});
